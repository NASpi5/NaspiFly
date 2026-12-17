"""Test setup: temp data dir, fake keys, and a mock HTTP layer that imitates every provider."""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.update({
    "DATA_DIR": tempfile.mkdtemp(prefix="puntuale-test-"),
    "SCHEDULER_ENABLED": "0",
    "PUBLIC_URL": "https://server.example.ts.net:10017",
    "NTFY_URL": "http://ntfy.test",
    "NTFY_TOKEN": "tk_test",
    "NTFY_TOPIC": "travel",
    "FLIGHTAWARE_API_KEY": "fa-test",
    "AERODATABOX_API_KEY": "adb-test",
    "HSP_API_KEY": "hsp-test",
    "LDB_API_KEY": "ldb-test",
    "TRANSITOUS_CONTACT": "https://github.com/example/puntuale",
    "KIT_URL": "http://kit.test",
})

import httpx  # noqa: E402
import pytest  # noqa: E402

UTC = timezone.utc


class Mock:
    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.rfi_boards: dict = {}
        self.ntfy: list[dict] = []
        self.hsp_fail = False
        self.tfl_offset_days = 0
        self.adsb = {"ac": [], "msg": "No error", "now": 0, "total": 0}
        self.adsb_by_host: dict = {}  # host -> answer, for a plane one feed's receivers see and the other's don't
        self.adsb_asked: list[str] = []
        self.metar: list = []
        self.down: set[str] = set()  # hosts that hang until the client gives up
        self.fa_position_status = 200
        self.kit = self.kit_state()
        self.kit_down = False
        self.kit_patches: list[dict] = []
        self.kit_ops: set[str] = set()
        self.adb_headers: dict = {}  # quota headers RapidAPI would send with AeroDataBox answers

    def fa_inbound(self):
        """The flight bringing the plane for today's FR8346 in from Bari: due in 50 min late."""
        up = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=2)
        z = lambda d: d.isoformat().replace("+00:00", "Z")  # noqa: E731
        return {"ident": "RYR8345", "ident_iata": "FR8345", "fa_flight_id": "RYR8345-inbound", "registration": "EI-DCL",
                "origin": {"code": "LIBD", "code_icao": "LIBD", "code_iata": "BRI", "timezone": "Europe/Rome", "city": "Bari"},
                "destination": {"code": "EGSS", "code_icao": "EGSS", "code_iata": "STN", "timezone": "Europe/London", "city": "London"},
                "scheduled_out": z(up - timedelta(hours=3, minutes=20)), "actual_out": z(up - timedelta(hours=2, minutes=30)),
                "actual_off": z(up - timedelta(hours=2, minutes=18)), "estimated_on": z(up + timedelta(minutes=5)),
                "scheduled_in": z(up - timedelta(minutes=40)), "estimated_in": z(up + timedelta(minutes=10)),
                "departure_delay": 50 * 60, "arrival_delay": 50 * 60, "status": "En Route / Delayed",
                "cancelled": False, "diverted": False}

    # --- Kit (the packing and locker app on the same Pi) -----------------
    @staticmethod
    def kit_state():
        """Two luggage places, the gym bag and a gym locker with a PIN, and a code-only locker."""
        item = lambda iid, name, loc, qty, **more: {"id": iid, "name": name, "kind": "count", "qty": qty, "min": 0,  # noqa: E731
                                                    "remind": False, "icon": "package", "loc": loc,
                                                    "created": 1765000000000, "updated": 1765000000000, **more}
        return {"rev": 41, "locations": [
            {"id": "bag", "name": "Gym bag", "short": "Gym bag", "icon": "bag", "tone": 5},
            {"id": "gym", "name": "Gym locker", "short": "Gym", "icon": "locker", "tone": 0, "pin": "4821"},
            {"id": "backpack", "name": "Backpack", "short": "Backpack", "icon": "backpack", "tone": 2, "group": "luggage"},
            {"id": "case1", "name": "Suitcase 1", "short": "Suitcase 1", "icon": "suitcase", "tone": 1, "group": "luggage"},
        ], "items": [
            item("a1b2c3d4", "Towel", "bag", 1, min=1, remind=True),
            item("0a0b0c0d", "Passport", "backpack", 0),
            item("1a1b1c1d", "Phone charger", "backpack", 1),
            item("2a2b2c2d", "Swimsuit", "case1", 0, note="the blue one"),
            item("3a3b3c3d", "Socks", "case1", 3),
        ], "lockers": [{"id": "9f9f9f9f", "name": "Locker 12", "pin": "7305"}],
            "remind": {"at": "20:00", "topic": "kit", "ready": True, "last": None}}

    def kit_api(self, request: httpx.Request) -> httpx.Response:
        if self.kit_down:
            raise httpx.ConnectError("Connection refused", request=request)
        assert "sec-fetch-site" not in request.headers  # Kit refuses cross-site requests
        path = request.url.path
        if request.method == "GET" and path == "/api/state":
            return httpx.Response(200, json=self.kit)
        m = re.fullmatch(r"/api/items/([a-f0-9]{8})", path)
        if request.method == "PATCH" and m:
            if "application/json" not in request.headers.get("content-type", ""):
                return httpx.Response(415, json={"error": "JSON only"})
            op = request.headers.get("x-kit-op")
            if op is not None and not re.fullmatch(r"[a-f0-9]{8,32}", op):
                return httpx.Response(400, json={"error": "bad X-Kit-Op"})
            body = json.loads(request.content)
            self.kit_patches.append({"id": m.group(1), "body": body, "op": op})
            it = next((x for x in self.kit["items"] if x["id"] == m.group(1)), None)
            if it is None:
                return httpx.Response(404, json={"error": "that item is gone"})
            if op not in self.kit_ops:
                it["qty"] = max(0, min(999, int(body["qty"])))
                self.kit["rev"] += 1
                if op:
                    self.kit_ops.add(op)
            return httpx.Response(200, json={"item": it, "rev": self.kit["rev"]})
        return httpx.Response(404, json={"error": "not found"})

    # --- fixtures -------------------------------------------------------
    def fa_flights(self):
        now = datetime.now(UTC).replace(hour=6, minute=25, second=0, microsecond=0)
        delays = [5, 0, 20, 45, -3, 12, 0, 70, 8, None]  # None = cancelled
        flights = []
        for i, d in enumerate(delays, start=1):
            sd = now - timedelta(days=i)
            si = sd + timedelta(hours=2, minutes=40)
            f = {
                "ident": "RYR8346", "ident_icao": "RYR8346", "ident_iata": "FR8346",
                "fa_flight_id": f"RYR8346-{int(sd.timestamp())}-schedule-0001", "operator": "RYR", "operator_icao": "RYR",
                "origin": {"code": "EGSS", "code_icao": "EGSS", "code_iata": "STN", "timezone": "Europe/London", "name": "London Stansted", "city": "London"},
                "destination": {"code": "LIBD", "code_icao": "LIBD", "code_iata": "BRI", "timezone": "Europe/Rome", "name": "Bari Karol Wojtyla", "city": "Bari"},
                "scheduled_out": sd.isoformat().replace("+00:00", "Z"), "scheduled_in": si.isoformat().replace("+00:00", "Z"),
                "scheduled_off": (sd + timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
                "cancelled": d is None, "diverted": False, "status": "Cancelled" if d is None else "Arrived / Gate Arrival",
                "gate_origin": "45", "terminal_origin": None, "gate_destination": None, "terminal_destination": None,
                "baggage_claim": "3",
            }
            if d is not None:
                f.update({
                    "actual_out": (sd + timedelta(minutes=d)).isoformat().replace("+00:00", "Z"),
                    "actual_off": (sd + timedelta(minutes=d + 14)).isoformat().replace("+00:00", "Z"),
                    "actual_in": (si + timedelta(minutes=d - 2)).isoformat().replace("+00:00", "Z"),
                    "departure_delay": d * 60, "arrival_delay": (d - 2) * 60,
                })
            flights.append(f)
        # today's/upcoming instance (for live tests)
        up = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=2)
        flights.append({
            "ident": "RYR8346", "ident_iata": "FR8346", "fa_flight_id": "RYR8346-upcoming", "operator_icao": "RYR",
            "origin": {"code_iata": "STN", "timezone": "Europe/London", "name": "London Stansted", "city": "London"},
            "destination": {"code_iata": "BRI", "timezone": "Europe/Rome", "name": "Bari", "city": "Bari"},
            "scheduled_out": up.isoformat().replace("+00:00", "Z"),
            "estimated_out": (up + timedelta(minutes=35)).isoformat().replace("+00:00", "Z"),
            "scheduled_in": (up + timedelta(hours=2, minutes=40)).isoformat().replace("+00:00", "Z"),
            "estimated_in": (up + timedelta(hours=3, minutes=10)).isoformat().replace("+00:00", "Z"),
            "departure_delay": 35 * 60, "arrival_delay": 30 * 60, "cancelled": False, "diverted": False,
            "status": "Scheduled / Delayed", "gate_origin": "47", "terminal_origin": None,
            "registration": "EI-DCL", "aircraft_type": "B738", "inbound_fa_flight_id": "RYR8345-inbound",
        })
        return {"flights": flights, "links": None, "num_pages": 1}

    def adb_status(self, date):
        return [{
            "departure": {"airport": {"icao": "EGSS", "iata": "STN", "name": "London Stansted", "shortName": "Stansted",
                                      "municipalityName": "London", "location": {"lat": 51.885, "lon": 0.235},
                                      "countryCode": "GB", "timeZone": "Europe/London"},
                          "scheduledTime": {"utc": f"{date} 06:25Z", "local": f"{date} 06:25+00:00"}, "terminal": "1",
                          "quality": ["Basic"]},
            "arrival": {"airport": {"icao": "LIBD", "iata": "BRI", "name": "Bari Karol Wojtyla", "shortName": "Bari",
                                    "municipalityName": "Bari", "location": {"lat": 41.1389, "lon": 16.7606},
                                    "countryCode": "IT", "timeZone": "Europe/Rome"},
                        "scheduledTime": {"utc": f"{date} 09:05Z", "local": f"{date} 10:05+01:00"}, "quality": ["Basic"]},
            "number": "FR 8346", "status": "Expected", "codeshareStatus": "IsOperator",
            "airline": {"name": "Ryanair", "iata": "FR", "icao": "RYR"},
        }]

    def adb_delays(self):
        pct = [-6, -4, -3, -2, -1, 0, 1, 2, 4, 6, 8, 10, 12, 14, 18, 24, 31, 40, 70]
        def ts(m):
            sign = "-" if m < 0 else ""
            m = abs(m)
            return f"{sign}{m // 60:02d}:{m % 60:02d}:00"
        entry = lambda icao: {
            "airportIcao": icao, "class": "Flight", "scheduledHourUtc": None, "medianDelay": "00:06:00",
            "delayPercentiles": [{"percentile": (i + 1) * 5, "delay": ts(v)} for i, v in enumerate(pct)],
            "numConsideredFlights": 180,
            "numFlightsDelayedBrackets": [{"delayedFrom": None, "delayedTo": "00:15:00", "num": 135, "percentage": 75.0},
                                          {"delayedFrom": "00:15:00", "delayedTo": None, "num": 45, "percentage": 25.0}],
            "fromUtc": "2026-05-26T00:00:00Z", "toUtc": "2026-11-25T00:00:00Z",
        }
        return {"number": "FR 8346", "origins": [entry("EGSS")], "destinations": [entry("LIBD")]}

    def hsp_metrics(self):
        return {"header": {"from_location": "LST", "to_location": "SSD"}, "Services": [
            {"serviceAttributesMetrics": {"origin_location": "LST", "destination_location": "SSD", "gbtt_ptd": "0440",
                                          "gbtt_pta": "0527", "toc_code": "LE", "matched_services": "20",
                                          "rids": ["202611038012345", "202611048012345", "202611058012345"]},
             "Metrics": [{"tolerance_value": "0", "num_not_tolerance": "11", "num_tolerance": "9", "percent_tolerance": "45", "global_tolerance": True},
                         {"tolerance_value": "1", "num_not_tolerance": "8", "num_tolerance": "12", "percent_tolerance": "60", "global_tolerance": False},
                         {"tolerance_value": "5", "num_not_tolerance": "3", "num_tolerance": "17", "percent_tolerance": "85", "global_tolerance": False},
                         {"tolerance_value": "15", "num_not_tolerance": "1", "num_tolerance": "19", "percent_tolerance": "95", "global_tolerance": False}]},
            {"serviceAttributesMetrics": {"origin_location": "LST", "destination_location": "SSD", "gbtt_ptd": "0441",
                                          "gbtt_pta": "0530", "toc_code": "LE", "matched_services": "5", "rids": ["X"]},
             "Metrics": []},
        ]}

    def hsp_details(self, rid):
        day = f"{rid[:4]}-{rid[4:6]}-{rid[6:8]}"
        ta = {"202611038012345": "0533", "202611048012345": "0527", "202611058012345": ""}[rid]
        return {"serviceAttributesDetails": {"date_of_service": day, "toc_code": "LE", "rid": rid, "locations": [
            {"location": "LST", "gbtt_ptd": "0440", "gbtt_pta": "", "actual_td": "0441", "actual_ta": "", "late_canc_reason": ""},
            {"location": "TOM", "gbtt_ptd": "0452", "gbtt_pta": "0451", "actual_td": "0454", "actual_ta": "0453", "late_canc_reason": ""},
            {"location": "SSD", "gbtt_ptd": "", "gbtt_pta": "0527", "actual_td": "", "actual_ta": ta, "late_canc_reason": "IA" if ta != "0527" else ""},
        ]}}

    def ldb_board(self):
        return {"locationName": "London Liverpool Street", "crs": "LST", "trainServices": [
            {"std": "04:40", "etd": "04:52", "platform": "5", "operator": "Stansted Express", "isCancelled": False,
             "delayReason": "This train has been delayed by a signalling problem",
             "destination": [{"locationName": "Stansted Airport", "crs": "SSD"}],
             "subsequentCallingPoints": [{"callingPoint": [
                 {"locationName": "Tottenham Hale", "crs": "TOM", "st": "04:52", "et": "05:04"},
                 {"locationName": "Stansted Airport", "crs": "SSD", "st": "05:27", "et": "05:39"}]}]}]}

    # --- Italian trains: Transitous timetable for REG 2549 Bari C. 07:05 -> Gioia 07:45 -> Taranto 08:25 ---
    IT_STOPS = [("BARI CENTRALE", "it-trenitalia_11119", None, "07:05", 41.1178, 16.8703),
                ("GIOIA DEL COLLE", "it-trenitalia_11505", "07:45", "07:46", 40.7997, 16.9236),
                ("TARANTO", "it-trenitalia_11465", "08:25", None, 40.4823, 17.2154)]

    @staticmethod
    def rome_iso(day, hhmm):
        from zoneinfo import ZoneInfo
        if not hhmm:
            return None
        h, m = (int(x) for x in hhmm.split(":"))
        dt = datetime.combine(day, datetime.min.time().replace(hour=h, minute=m), tzinfo=ZoneInfo("Europe/Rome"))
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def it_place(self, day, i):
        name, sid, arr, dep, lat, lon = self.IT_STOPS[i]
        return {"name": name, "stopId": sid, "lat": lat, "lon": lon,
                "scheduledArrival": self.rome_iso(day, arr), "arrival": self.rome_iso(day, arr),
                "scheduledDeparture": self.rome_iso(day, dep), "departure": self.rome_iso(day, dep)}

    def tr_stoptimes(self, params):
        from zoneinfo import ZoneInfo
        day = datetime.fromisoformat(params["time"].replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Rome")).date()
        trip_id = f"{day:%Y%m%d}_07:05_it-trenitalia_REG-2549"
        other = {"place": {**self.it_place(day, 0), "scheduledDeparture": self.rome_iso(day, "06:40")},
                 "mode": "REGIONAL_RAIL", "realTime": False, "headsign": "FOGGIA", "agencyName": "TRENITALIA",
                 "tripId": f"{day:%Y%m%d}_06:40_it-trenitalia_REG-4300", "routeShortName": "REG",
                 "tripShortName": "4300", "displayName": "REG 4300"}
        ours = {"place": self.it_place(day, 0), "mode": "REGIONAL_RAIL", "realTime": False, "headsign": "TARANTO",
                "agencyName": "TRENITALIA", "tripId": trip_id, "routeShortName": "REG", "tripShortName": "2549",
                "displayName": "REG 2549"}
        return {"stopTimes": [other, ours]}

    def tr_trip(self, trip_id):
        day = datetime.strptime(trip_id[:8], "%Y%m%d").date()
        return {"legs": [{"tripId": trip_id, "mode": "REGIONAL_RAIL", "realTime": False, "displayName": "REG 2549",
                          "from": self.it_place(day, 0), "intermediateStops": [self.it_place(day, 1)],
                          "to": self.it_place(day, 2)}]}

    # --- RFI station boards ---
    RFI_STATIONS = [("595", "BARI CENTRALE"), ("1500", "GIOIA DEL COLLE"), ("2700", "TARANTO"),
                    ("1325", "FIRENZE SANTA MARIA NOVELLA"), ("1122", "CIVITANOVA MARCHE-MONTEGRANARO"),
                    ("2345", "RHO"), ("3098", "RHO FIERA"), ("3182", "TRIESTE AIRPORT"), ("2331", "REGGIO EMILIA"),
                    ("4054", "REGGIO EMILIA AV MEDIOPADANA"), ("942", "BOLOGNA C.LE/AV"), ("683", "BOLOGNA CENTRALE"),
                    ("2489", "S.DONA' DI PIAVE-JESOLO"), ("2487", "S.DONATO MILANESE"), ("1336", "FORLI'")] + [
                       (str(9000 + i), f"STAZIONE {i}") for i in range(60)]

    def rfi_home(self):
        opts = "".join(f'<option value="{pid}">{name}</option>' for pid, name in self.RFI_STATIONS)
        return (f'<html><body><form action="/ArriviPartenze/ArrivalsDepartures/Monitor">'
                f'<select id="PlaceId" name="PlaceId">{opts}</select></form></body></html>')

    @staticmethod
    def rfi_row(num, station, hhmm, delay="", platform="", now=False, arrivals=False, operator="TRENITALIA",
                cat="REG", note="", day="20261208"):
        lamp = '<img class="exlampeggio" alt="Si" src="/ArriviPartenze/Resources/Images/LampeggioGold.png">' if now else ""
        flag = "HInArrivo" if arrivals else "HInPartenza"
        return f"""<tr id="{num}" name="treno" class="row yellowRow">
          <td id="RVettore" headers="HVettore" scope="row" class="Vettore_classtd"><img alt="{operator}" class="logoCliente" src="data:image/gif;base64,R0lGOD"></td>
          <td id="RCategoria" headers="HCategoria"><img alt="Categoria {cat}" class="logoCategoria" src="data:image/gif;base64,R0lGOD"></td>
          <td id="RTreno" headers="HTreno">{num}</td>
          <td id="RStazione" headers="HStazione"><div> {station} </div></td>
          <td id="ROrario" headers="HOrario">{hhmm}</td>
          <td id="RRitardo" headers="HRitardo">{delay}</td>
          <td id="RBinario" headers="HBinario"><div> {platform} </div></td>
          <td id="RExLampeggio" headers="{flag}">{lamp}</td>
          <td id="RDettagli" headers="HDettagli"><button id="btn_{day}10{num}" class="ApriFermateSuccessive" onclick="x()">
            <img class="infologo" alt="Maggiori informazioni treno {num}" src="/i.png"></button>
            <div class="popup"><table><tr><td>Treno {num}</td></tr><tr><td>Fermate successive FERMA A: X (10:00)</td></tr></table>
            <p>Informazioni</p><p>{note}</p></div></td>
        </tr>"""

    def rfi_monitor(self, params):
        rows = self.rfi_boards.get((params.get("placeId"), "a" if params.get("arrivals") == "True" else "d"), [])
        return (f'<html><body><table class="monitors" id="monitor" aria-label="testo"><tr><th id="HTreno">Treno</th></tr>'
                f'{"".join(rows)}</table></body></html>')

    def tfl(self, request):
        # Imitate the planner: arrive 13 min before an "Arriving" time, or leave 5 min after a "Departing" one.
        q = request.url.params
        when = datetime.strptime(q["date"] + q["time"], "%Y%m%d%H%M")
        when += timedelta(days=self.tfl_offset_days)
        if q.get("timeIs") == "Arriving":
            end = when - timedelta(minutes=13)
            start = end - timedelta(minutes=52)
        else:
            start = when + timedelta(minutes=5)
            end = start + timedelta(minutes=52)
        return {"journeys": [
            {"startDateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "duration": 52, "arrivalDateTime": end.strftime("%Y-%m-%dT%H:%M:%S"),
             "legs": [
                 {"duration": 8, "instruction": {"summary": "Walk to Tottenham Court Road"}, "mode": {"id": "walking", "name": "walking"},
                  "departurePoint": {"commonName": "Home"}, "arrivalPoint": {"commonName": "Tottenham Court Road"}, "routeOptions": [{"name": ""}]},
                 {"duration": 4, "instruction": {"summary": "Central line to Liverpool Street"}, "mode": {"id": "tube", "name": "tube"},
                  "routeOptions": [{"name": "Central"}], "departurePoint": {"commonName": "Tottenham Court Road"}, "arrivalPoint": {"commonName": "Liverpool Street"}},
                 {"duration": 40, "instruction": {"summary": "Stansted Express to Stansted Airport"}, "mode": {"id": "national-rail"},
                  "routeOptions": [{"name": "Stansted Express"}], "departurePoint": {"commonName": "Liverpool Street"},
                  "arrivalPoint": {"commonName": "Stansted Airport"}}],
             "fare": {"totalCost": 2140}},
        ]}

    def transitous_plan(self, request):
        # Leaves 5 min after the asked-for time, like a real planner.
        t = request.url.params["time"]
        start = datetime.fromisoformat(t.replace("Z", "+00:00")) + timedelta(minutes=5)
        fmt = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        return {"requestParameters": {}, "debugOutput": {}, "from": {}, "to": {}, "direct": [], "previousPageCursor": "", "nextPageCursor": "",
                "itineraries": [{"duration": 3600, "startTime": fmt(start), "endTime": fmt(start + timedelta(hours=1)), "transfers": 0, "id": "1",
                                 "legs": [{"mode": "WALK", "duration": 300, "from": {"name": "Airport"}, "to": {"name": "Bari Aeroporto"}},
                                          {"mode": "REGIONAL_RAIL", "duration": 1200, "displayName": "FM2", "headsign": "Bari Centrale",
                                           "from": {"name": "Bari Aeroporto"}, "to": {"name": "Bari Centrale"}, "agencyName": "Ferrotramviaria"},
                                          {"mode": "WALK", "duration": 20, "from": {"name": "x"}, "to": {"name": "y"}},
                                          {"mode": "WALK", "duration": 240, "from": {"name": "Bari Centrale"}, "to": {"name": "Centre"}}]}]}

    # --- Wikimedia (destination photos) ----------------------------------
    WIKI_FILES = {"Q1214": "Bari lungomare.jpg", "Q84": "London skyline.jpg", "Q8977": "Stansted terminal.jpg",
                  "Q490": "Milano Duomo.jpg", "Q1543": "Coreografia Curva Sud.jpg"}

    def wiki_summary(self, lang, title):
        if title == "Bari":
            return {"type": "standard", "title": "Bari", "lang": lang, "coordinates": {"lat": 41.125, "lon": 16.866},
                    "wikibase_item": "Q1214",
                    "originalimage": {"source": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Bari_collage.jpg"}}
        if title == "London":
            return {"type": "standard", "title": "London", "lang": lang, "coordinates": {"lat": 51.507, "lon": -0.1275},
                    "wikibase_item": "Q84"}
        if title == "Milan" and lang == "it":  # Italian Wikipedia's "Milan" is the football club
            return {"type": "standard", "title": "Associazione Calcio Milan", "description": "club calcistico italiano di Milano",
                    "coordinates": {"lat": 45.478, "lon": 9.124}, "wikibase_item": "Q1543"}
        if title == "Milan":
            return {"type": "standard", "title": "Milan", "description": "Second-largest city in Italy",
                    "coordinates": {"lat": 45.4669, "lon": 9.19}, "wikibase_item": "Q490"}
        return None

    def wiki_geosearch(self):
        return [({"pageid": 1, "title": "Stansted Airport railway station", "dist": 40.0}, "Railway station in Essex, England", "Q1"),
                ({"pageid": 2, "title": "London Stansted Airport", "dist": 300.0}, "Airport in Essex, England", "Q8977"),
                ({"pageid": 3, "title": "Takeley", "dist": 2100.0}, "Village in Essex, England", "Q2000")]

    def wikimedia_image(self):
        return b"\xff\xd8\xff\xe0" + b"\x00" * 64

    def wikimedia(self, host, path, q):
        if host.endswith(".wikipedia.org"):
            m = re.match(r"^/api/rest_v1/page/summary/(.+)$", path)
            if m:
                s = self.wiki_summary(host.split(".")[0], unquote(m.group(1)).replace("_", " "))
                return httpx.Response(200, json=s) if s else httpx.Response(404, json={"type": "not_found"})
            if q.get("list") == "geosearch":
                return httpx.Response(200, json={"query": {"geosearch": [h for h, _, _ in self.wiki_geosearch()]}})
            if q.get("prop") == "description|pageprops":
                return httpx.Response(200, json={"query": {"pages": [
                    {"pageid": h["pageid"], "title": h["title"], "description": d, "pageprops": {"wikibase_item": qid}}
                    for h, d, qid in self.wiki_geosearch()]}})
        if host == "www.wikidata.org":
            f = self.WIKI_FILES.get(q.get("entity"))
            return httpx.Response(200, json={"claims": {"P18": [{"mainsnak": {"datavalue": {"value": f, "type": "string"}}}]} if f else {}})
        if host == "commons.wikimedia.org":
            name = q.get("titles", "").removeprefix("File:")
            enc = quote(name.replace(" ", "_"))
            return httpx.Response(200, json={"query": {"pages": [{"title": f"File:{name}", "imageinfo": [{
                "thumburl": f"https://upload.wikimedia.org/wikipedia/commons/thumb/x/xy/{enc}/1280px-{enc}",
                "descriptionurl": f"https://commons.wikimedia.org/wiki/File:{enc}", "mime": "image/jpeg",
                "extmetadata": {"Artist": {"value": "<a href=\"//commons.wikimedia.org/wiki/User:Jane\">Jane Doe</a>"},
                                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0"}}}]}]}})
        if host == "upload.wikimedia.org":
            return httpx.Response(200, content=self.wikimedia_image(), headers={"Content-Type": "image/jpeg"})
        return None

    # --- router ---------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host, path = request.url.host, request.url.path
        if host in self.down:
            raise httpx.ConnectTimeout("timed out", request=request)
        if host == "aeroapi.flightaware.com":
            assert request.headers.get("x-apikey") == "fa-test"
            if path.endswith("/position"):
                if self.fa_position_status != 200:
                    return httpx.Response(self.fa_position_status, text="Internal error")
                return httpx.Response(200, json={"fa_flight_id": path.split("/")[-2], "last_position": {
                    "latitude": 46.2, "longitude": 8.9, "altitude": 370, "groundspeed": 452, "heading": 138,
                    "timestamp": "2026-12-03T10:00:00Z", "update_type": "A"}})
            if path.endswith("/flights/RYR8345-inbound"):
                return httpx.Response(200, json={"flights": [self.fa_inbound()]})
            return httpx.Response(200, json=self.fa_flights())
        if host in ("api.adsb.lol", "opendata.adsb.fi"):
            self.adsb_asked.append(path)
            return httpx.Response(200, json=self.adsb_by_host.get(host, self.adsb))
        if host == "aviationweather.gov":
            return httpx.Response(200, json=self.metar)
        if host == "aerodatabox.p.rapidapi.com":
            assert request.headers.get("X-RapidAPI-Key") == "adb-test"
            if path.endswith("/delays"):
                return httpx.Response(200, json=self.adb_delays(), headers=self.adb_headers)
            m = re.match(r"^/flights/number/([A-Z0-9]+)/(\d{4}-\d{2}-\d{2})$", path)
            if m:
                return httpx.Response(200, json=self.adb_status(m.group(2)), headers=self.adb_headers)
        if host == "api1.raildata.org.uk":
            if path.endswith("/serviceMetrics"):
                assert request.headers.get("x-apikey") == "hsp-test"
                if self.hsp_fail:
                    return httpx.Response(504, text="Gateway Timeout")
                return httpx.Response(200, json=self.hsp_metrics())
            if path.endswith("/serviceDetails"):
                return httpx.Response(200, json=self.hsp_details(json.loads(request.content)["rid"]))
            if "/GetDepBoardWithDetails/" in path:
                assert request.headers.get("x-apikey") == "ldb-test"
                return httpx.Response(200, json=self.ldb_board())
        if host == "iechub.rfi.it":
            if path.endswith("/Home"):
                return httpx.Response(200, text=self.rfi_home())
            if path.endswith("/Monitor"):
                return httpx.Response(200, text=self.rfi_monitor(request.url.params))
        if host == "api.tfl.gov.uk":
            return httpx.Response(200, json=self.tfl(request))
        if host == "api.transitous.org":
            # Transitous' policy: app name, version and a contact in the User-Agent.
            assert request.headers["User-Agent"].startswith("NaspiFly/") and os.environ["TRANSITOUS_CONTACT"] in request.headers["User-Agent"]
            if path.startswith("/api/v7/"):
                return httpx.Response(404, text="not found")
            if path == "/api/v6/stoptimes":
                return httpx.Response(200, json=self.tr_stoptimes(request.url.params))
            if path == "/api/v6/trip":
                return httpx.Response(200, json=self.tr_trip(request.url.params["tripId"]))
            if path == "/api/v6/plan":
                return httpx.Response(200, json=self.transitous_plan(request))
            if path == "/api/v1/geocode" and request.url.params.get("type") == "STOP" and \
                    request.url.params.get("text", "").lower() in ("bari centrale", "taranto"):
                i = 2 if request.url.params["text"].lower() == "taranto" else 0
                name, sid, _a, _d, lat, lon = self.IT_STOPS[i]
                return httpx.Response(200, json=[
                    {"type": "STOP", "name": name, "id": f"{sid}:station", "lat": lat, "lon": lon, "tokens": [],
                     "areas": [{"name": "Puglia"}], "score": 1, "country": "IT", "modes": ["REGIONAL_RAIL", "HIGHSPEED_RAIL"]},
                    {"type": "STOP", "name": f"{name} (bus)", "id": "it-bus_1", "lat": lat, "lon": lon, "tokens": [],
                     "areas": [], "score": 0.5, "country": "IT", "modes": ["BUS"]}])
            if path == "/api/v1/geocode":
                return httpx.Response(200, json=[{"type": "PLACE", "name": "Bari", "id": "x", "lat": 41.1171, "lon": 16.8719,
                                                  "tokens": [], "areas": [{"name": "Puglia"}], "score": 1, "country": "IT"}])
        if "wiki" in host:
            res = self.wikimedia(host, path, request.url.params)
            if res is not None:
                return res
        if host == "ntfy.test":
            assert request.headers.get("Authorization") == "Bearer tk_test"
            self.ntfy.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "abc"})
        if host == "kit.test":
            return self.kit_api(request)
        if host == "api.postcodes.io":
            return httpx.Response(200, json={"result": {"postcode": "WC1B 3DG", "latitude": 51.5194, "longitude": -0.1270, "admin_district": "Camden"}})
        return httpx.Response(599, text=f"unmocked {request.method} {request.url}")


@pytest.fixture()
def mock(monkeypatch):
    from app.providers import http as h
    m = Mock()
    real = httpx.AsyncClient  # the app builds its own client (its User-Agent, timeouts); only the wire is replaced
    monkeypatch.setattr(h.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(m.handler), **kw))
    h._client = None
    from app.providers import hsp, kit, transitous
    hsp.MIN_INTERVAL_S = 0
    hsp._lock = None
    transitous._versions.clear()
    kit.forget()
    yield m
    h._client = None


@pytest.fixture()
def client(mock):
    from fastapi.testclient import TestClient
    from app import db
    from app.main import app
    with TestClient(app) as c:
        for t in ("reminders", "live", "archive", "trips", "places", "observations", "cache", "settings", "usage", "usage_day"):
            db.execute(f"DELETE FROM {t}")
        yield c
