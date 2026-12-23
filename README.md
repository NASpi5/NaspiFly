# NaspiFly

A private trip companion that runs on your own server and installs on your phone as an app.

- **How often is it late?** Real delay history for the flight or train you're about to take:
  share on time, typical delay, how often it's 30+ min late or cancelled, and the last runs as a bar chart.
  With enough runs it also says why: whether delays start at the gate or build up on the way, the worst
  weekday, recent cancellations.
- **Reminders** pushed through your own ntfy: pack list and passport the night before (same morning for
  afternoon departures), online check-in, time to leave (worked out from your home with live journey
  planning), "train in 20 min" with the platform, plus your own ("don't forget your passport", 1 day before…).
- **Live alerts on travel day**: delays, cancellations, gate or platform, and "landed" with the way home.
- **Getting there and onward**: the main public-transport options from where you arrive to your home,
  where you're staying, or the city centre, sensible routes first (fewer changes beat a minute saved), with
  a Directions button for your maps app. TfL inside London, Transitous everywhere else.
- **One booking, several legs**: trips with the same booking reference show together, a connection shows as
  a connection (no routes into a city you only change planes in), and the app flags a leg saved on the wrong
  day or a booking reference typed as a flight number, with a one-tap fix.
- **Your plane before take-off, and why it's late**: the live map shows the plane flying in to collect you,
  when it lands and what that means for your departure once it has been turned round. Under the status, the
  likely reasons in plain words: the late incoming plane, fog, storms, snow or strong wind at either airport,
  or what the airline or rail operator says.
- **Maps that work offline**: drawn on your phone from land and country borders the app keeps, with no map
  tiles: drag, pinch, double-tap, full screen, tap a plane or an airport. In the air with no signal, the map
  and the progress panel keep going from the last times known.
- **Plane Wi-Fi mode**: one tap on the live card and that flight updates every 5 minutes in a few hundred bytes
  (nothing at all when nothing has changed), for slow or paid Wi-Fi on board. It is kept for that flight only,
  and so are its last answers, so the trip reopens in the air from them even with no signal.
- **Archive and a map of past trips**: every trip you take is kept with its real times and delays, from two
  hours after it arrives, and stays when you delete the trip. A map of every route you've taken, totals
  (flights, km, airports, countries), and older flights added by hand.
- **Your year in travel**: in December and January, the year as full-screen stories: how far you went (laps
  of the Earth, the way to the Moon), hours in the air, countries, top route and airline, punctuality,
  records, your travel type, and a summary picture to share. Any year in the archive, any time.
- **Kit link** (optional): if you run Kit, the packing app, on the same machine, its bags show on each trip's
  packing list. Ticks are saved in Kit, and what's still unpacked goes into the night-before and
  time-to-leave pushes.
- **Private by design**: everything (trips, the archive of past trips, booking refs, places, history) lives
  in one SQLite file on your server. No accounts, analytics, CDNs, map tiles or third-party scripts. Providers
  see flight and train numbers, station names and codes, and coordinates (your own places are rounded to
  ~100 m first). What you type into place and Italian station search goes to Transitous and postcodes.io,
  and destination names go to Wikimedia for the photos. The free plane-position feeds (adsb.lol, adsb.fi)
  see only the plane's registration, and aviationweather.gov only the two airport codes. Kit is asked on the
  same machine, and only its bags and what's in them are taken, never its lockers or PINs.

## Data sources

| What | Source | Cost | Key |
|---|---|---|---|
| Flight history (last ~10 days of real times), live status, the flight bringing your plane in, and the plane's position on the live map when the free feeds below can't see it | [FlightAware AeroAPI](https://www.flightaware.com/aeroapi/portal) Personal tier | First $5/month free; the incoming flight is one more $0.005 look per update, from 6 hours before you leave until it lands; a position costs $0.01 and is fetched at most every 3 minutes per flight, only while the plane is in the air, its page is open and ADS-B can't see it; app caps itself at `FLIGHTAWARE_BUDGET_USD` | `FLIGHTAWARE_API_KEY` |
| Where your plane is, in the air and before take-off (while it flies in to collect you) | Community ADS-B receivers: [adsb.lol](https://adsb.lol/), then [adsb.fi](https://adsb.fi/) | Free, no key; asked by the plane's registration only. adsb.lol data is under the ODbL; adsb.fi's open data is for personal, non-commercial use | `ADSB_POSITIONS` |
| Airport weather (METAR): fog, storms, snow and wind named as likely reasons for a delay | [aviationweather.gov](https://aviationweather.gov/data/api/) | Free, no key; asked by airport code only, for your flight's two airports on travel day | `AIRPORT_WEATHER` |
| Flight long-run delay stats (median, percentiles), flight lookup by number + date | [AeroDataBox](https://aerodatabox.com/) via RapidAPI or API.Market | Free Basic plan: 400 units/month; app caps itself at `AERODATABOX_MAX_UNITS_PER_MONTH` | `AERODATABOX_API_KEY` |
| UK rail history (up to a year per service) | National Rail HSP on the [Rail Data Marketplace](https://raildata.org.uk/) | Free | `HSP_API_KEY` |
| UK rail live departures and platforms | Darwin Live Departure Board on the Rail Data Marketplace | Free | `LDB_API_KEY` |
| Italian train timetables (find a train by number, its stops) | [Transitous](https://transitous.org/api/) | Free for open-source, non-commercial apps | `TRANSITOUS_CONTACT` |
| Italian trains live (delay, platform, cancellations, all operators) and their delay history | RFI station boards ([iechub.rfi.it](https://iechub.rfi.it/ArriviPartenze/ArrivalsDepartures/Home)), the screens in every Italian station | Free, no key; read only while one of your trains is due at a station | – |
| Journeys in London | [TfL Unified API](https://api-portal.tfl.gov.uk/) | Free (key optional) | `TFL_APP_KEY` |
| Journeys elsewhere, address search | [Transitous](https://transitous.org/api/) | Free for open-source, non-commercial apps | `TRANSITOUS_CONTACT` |
| UK postcode lookup | postcodes.io | Free, no key | – |
| Destination photos on the trip cards | [Wikimedia Commons](https://commons.wikimedia.org/) (via Wikipedia and Wikidata), fetched and kept by the server | Free, no key; each photo is credited on its trip | `DESTINATION_PHOTOS` |
| Bags to pack (optional) | Kit, the packing app, on the same machine | Free, asked on loopback only | `KIT_URL` |

Every source is optional: the app shows what it has and says what's missing.

**Usage and limits** (Settings, then *Every API: usage, limits and costs*): what each source has been asked
this month and today, a 30-day chart, and for the two paid ones how much of their monthly limit is used, where
the month ends at the pace so far, and when the count starts again (the 1st, UTC). The `.env` values
(`FLIGHTAWARE_BUDGET_USD`, `AERODATABOX_MAX_UNITS_PER_MONTH`) are the ceilings; the page can set a lower limit
or pause either source. A push goes out at 80% of a limit and when it's reached, once a month each, and the
home screen says so too. These are NaspiFly's own counts, at the providers' list prices. RapidAPI also says how
much of your plan is left with every answer, and the page shows that as last seen. FlightAware has no API for
your account's spend: the official figure is on the [AeroAPI portal](https://www.flightaware.com/aeroapi/portal/).

Getting the keys:
- **FlightAware**: on the [AeroAPI page](https://www.flightaware.com/commercial/aeroapi/) pick *Personal*,
  *Get started*. It needs a card on file. Keys are under *My AeroAPI > API Keys*.
- **AeroDataBox**: on [RapidAPI](https://rapidapi.com/aedbx-aedbx/api/aerodatabox/pricing) pick *Basic*,
  *Start Free Plan*, then copy the `X-RapidAPI-Key` value from any endpoint's code example.
  With an API.Market key instead, set `AERODATABOX_VIA=apimarket`.
- **National Rail**: [register](https://raildata.org.uk/registerPartner) as "Individual not affiliated with
  a company", then subscribe (free) to *Live Departure Board* and *Historical Service Performance (HSP)*.
  Each subscription's *Specification* tab shows its own consumer key and endpoint. Set `HSP_URL` / `LDB_URL`
  only if your endpoint differs from the defaults in `.env.example` (the product root or any operation URL
  from that tab both work).
- **TfL** (optional): [api-portal.tfl.gov.uk](https://api-portal.tfl.gov.uk/).

Notes on the data:
- Italian railways publish no delay history, so NaspiFly notes how late each Italian train you track reaches
  your station every day, from the day you add the trip: a train stays on RFI's arrival board, with its
  delay, until it pulls in. The picture sharpens each day.
- ViaggiaTreno's API answers scripts with 403 (it's meant for its own web page), so NaspiFly doesn't use it.
- FlightAware's Personal tier only reaches ~10 days back; NaspiFly keeps every finished flight it sees,
  so history for routes you fly grows over time.
- AeroDataBox's on-time share is estimated from its delay percentiles (marked "about").
- A plane parked at the gate, or out over the sea, reaches no ADS-B receiver. In the air the map then uses
  FlightAware's position, or works it out from the take-off and landing times (and says so).

## Deploy (Raspberry Pi / any Docker host)

NaspiFly was called Puntuale until December 2026. To update an install from then:

- Remove the old container first, `docker stop puntuale && docker rm puntuale`: the container has a new name, so
  `docker compose up` would start a second one beside it. (If the old one is still running, the new one won't
  start, and says why.)
- On the first start the data file `data/puntuale.db` is renamed `data/naspifly.db`. To go back to a version from
  before the rename: `docker compose down`, then rename `data/naspifly.db` back to `data/puntuale.db`, and with it
  `naspifly.db-wal` and `naspifly.db-shm` if they are there. An old version started without this starts empty.
- A browser keeps what it had kept for offline use. The Android app changed its package to `app.naspifly` in
  version 1.3.0, so it is a new app and starts empty: uninstall the old one, install 1.3.0 and enter your server
  address, then open your upcoming trips once (so they open with no signal) and choose your theme again. It also
  opens the old `puntuale://` notification links.

```sh
# 1. Put the folder on the server, e.g. ~/docker/naspifly, then:
cd ~/docker/naspifly
mkdir -p data
cp .env.example .env && nano .env        # keys, ntfy token, PUBLIC_URL

# 2. Build and start (listens on 127.0.0.1 only, on PORT from .env, default 8330)
docker compose up -d --build
docker logs -f naspifly

# 3. HTTPS on your tailnet (needed for the phone). Pick a free port, and use your PORT:
tailscale serve status
sudo tailscale serve --bg --https=10017 http://127.0.0.1:8330
```

**Phone**: open `https://<server>.<tailnet>.ts.net:10017` in your browser and use *Install app* /
*Add to Home screen*. Then in Settings: add Home ("Use my location" never leaves your phone and server)
and tap *Send a test*.

**ntfy**: subscribe to the topic (`NTFY_TOPIC`, default `travel`) in the ntfy app. If your server denies
access by default, give the token's user write access and your phone's user read access, e.g.
`docker exec ntfy ntfy access <user> travel rw`.

**Updating**: `git pull && docker compose up -d --build` (or replace the files). Your data stays in
`./data` and your settings in `.env`; back them up with the rest of the folder.

## Kit, your packing app (optional)

If Kit runs on the same machine, set `KIT_URL=http://127.0.0.1:8330` in `.env` and restart. Each trip's packing
list then starts with Kit's luggage: choose which bags the trip takes (until you do, every bag with something in
it) and tick things off; the ticks are saved in Kit. Unpacked Kit items go into the night-before and
time-to-leave pushes, the passport line included. Settings shows whether Kit is answering.

- Kit only answers on loopback. NaspiFly runs with host networking, so `127.0.0.1` reaches it.
- Kit and NaspiFly both default to port 8330: give NaspiFly another `PORT` (and point Tailscale Serve at it).
- Only Kit's luggage places are read: each bag's name and the names and counts of what's in it. Lockers, their
  PINs and every other place are dropped as soon as Kit's answer arrives.
- When Kit doesn't answer, the trip's own list still works and the pushes still go out, without Kit's items.

## Android app (optional)

`android/` is a small native shell around the web app: its own icon and window, back button, location
prompt for "Use my location", downloads (data export), and links to maps or websites opened in other apps.
It stores only your server address; everything else stays on the server, so the app rarely needs updating.

- **Get it**: download the APK from this repo's Releases page. The *Android app* workflow builds it on
  GitHub with the official Android SDK: run it from the Actions tab with *release* ticked (or push a tag
  like `app-v1.0.1`) to publish a new version. Locally: `ANDROID_HOME=... android/build.sh`.
- **First start** asks for the server address, e.g. `https://myserver.my-tailnet.ts.net:10017`.
  Change it later by long-pressing the app icon → *Server address*.
- **Notification taps open the app**: set `CLICK_URL=naspifly://open` in `.env`, then `docker compose up -d`
  (a restart keeps the old value).
- **Updates over the top** need the same signing key every time. Make one once, keep it safe, and add it
  to the repo as Actions secrets `ANDROID_KEYSTORE_B64` and `ANDROID_KEYSTORE_PASSWORD`:

  ```sh
  keytool -genkeypair -keystore naspifly.jks -alias naspifly -keyalg RSA -keysize 3072 -validity 10000 -dname "CN=NaspiFly"
  base64 -w0 naspifly.jks   # paste as ANDROID_KEYSTORE_B64
  ```

  Without them each build gets a throwaway key, so uninstall the old app before installing a new one.

## Publishing the code (needed for Transitous)

Transitous only serves open-source, non-commercial apps, sends no keys, and asks for a contact in the
User-Agent. Publish this folder (MIT licence included) and point `TRANSITOUS_CONTACT` at it:

```sh
git init -b main && git add . && git commit -m "NaspiFly"
gh repo create NaspiFly --public --source . --push
```

`.env` and `data/` are git-ignored, so keys and trips stay off GitHub. Keep `TRANSITOUS_CONTACT`
empty until the repo is public; London routing (TfL) works without it.

## Troubleshooting

The Rail Data Marketplace gateway is slow at times and allows ~1 request/second; HSP calls are spaced and
retried, and per-run details load in the background.

## Development

```sh
pip install -r requirements-dev.txt
pytest                       # all providers are mocked, no network needed
DATA_DIR=./data uvicorn app.main:app --reload --port 8330
```

## Credits and licences

NaspiFly is MIT-licensed. Rail data: National Rail Enquiries (Darwin, HSP). Journey planning powered by
TfL Open Data (contains OS data © Crown copyright and database rights) and [Transitous](https://transitous.org/sources/)
(© OpenStreetMap contributors). Airports: [mwgg/Airports](https://github.com/mwgg/Airports) (MIT).
GB stations: [davwheat/uk-railway-stations](https://github.com/davwheat/uk-railway-stations) (ODbL; the
derived `app/data/uk_stations.json` stays under the ODbL). Flight data: FlightAware, AeroDataBox.
Icons adapted from Material Symbols (Apache 2.0). Typeface: [Barlow](https://github.com/jpt/barlow) by Jeremy Tribby
(SIL Open Font License 1.1, see `static/fonts/`). Destination photos: Wikimedia Commons contributors, under the licence
shown with each photo; they are downloaded at run time and never stored in this repository. Maps: land and
country borders from [Natural Earth](https://www.naturalearthdata.com/) 1:50m (public domain) via
[world-atlas](https://github.com/topojson/world-atlas) (ISC), simplified by `tools/make_geo.py` into
`static/geo/world.json` (the maps on your phone) and by `tools/make_land.py` into `app/data/land.json` (the live map's
coastlines); each script says at the top how to run it. Plane positions: [adsb.lol](https://adsb.lol/) (ODbL) and
[adsb.fi](https://adsb.fi/) community receivers. Airport weather: [aviationweather.gov](https://aviationweather.gov/) (NOAA).
