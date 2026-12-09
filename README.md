# Puntuale

A private trip companion that runs on your own server and installs on your phone as an app.

- **How often is it late?** Real delay history for the flight or train you're about to take:
  share on time, typical delay, how often it's 30+ min late or cancelled, and the last runs as a bar chart.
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
- **Private by design**: everything (trips, booking refs, places, history) lives in one SQLite file on your
  server. No accounts, analytics, CDNs or third-party scripts. Providers see flight and train numbers,
  station names and codes, and coordinates (your own places are rounded to ~100 m first). What you type into
  place and Italian station search goes to Transitous and postcodes.io, and destination names go to Wikimedia for the photos.

## Data sources

| What | Source | Cost | Key |
|---|---|---|---|
| Flight history (last ~10 days of real times), live status, and the plane's position on the live map | [FlightAware AeroAPI](https://www.flightaware.com/aeroapi/portal) Personal tier | First $5/month free; a position costs $0.01 and is fetched at most every 3 minutes, only while the flight is in the air and its page is open; app caps itself at `FLIGHTAWARE_BUDGET_USD` | `FLIGHTAWARE_API_KEY` |
| Flight long-run delay stats (median, percentiles), flight lookup by number + date | [AeroDataBox](https://aerodatabox.com/) via RapidAPI or API.Market | Free Basic plan: 400 units/month; app caps itself at `AERODATABOX_MAX_UNITS_PER_MONTH` | `AERODATABOX_API_KEY` |
| UK rail history (up to a year per service) | National Rail HSP on the [Rail Data Marketplace](https://raildata.org.uk/) | Free | `HSP_API_KEY` |
| UK rail live departures and platforms | Darwin Live Departure Board on the Rail Data Marketplace | Free | `LDB_API_KEY` |
| Italian train timetables (find a train by number, its stops) | [Transitous](https://transitous.org/api/) | Free for open-source, non-commercial apps | `TRANSITOUS_CONTACT` |
| Italian trains live (delay, platform, cancellations, all operators) and their delay history | RFI station boards ([iechub.rfi.it](https://iechub.rfi.it/ArriviPartenze/ArrivalsDepartures/Home)), the screens in every Italian station | Free, no key; read only while one of your trains is due at a station | – |
| Journeys in London | [TfL Unified API](https://api-portal.tfl.gov.uk/) | Free (key optional) | `TFL_APP_KEY` |
| Journeys elsewhere, address search | [Transitous](https://transitous.org/api/) | Free for open-source, non-commercial apps | `TRANSITOUS_CONTACT` |
| UK postcode lookup | postcodes.io | Free, no key | – |
| Destination photos on the trip cards | [Wikimedia Commons](https://commons.wikimedia.org/) (via Wikipedia and Wikidata), fetched and kept by the server | Free, no key; each photo is credited on its trip | `DESTINATION_PHOTOS` |

Every source is optional: the app shows what it has and says what's missing.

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
- Italian railways publish no delay history, so Puntuale notes how late each Italian train you track reaches
  your station every day, from the day you add the trip: a train stays on RFI's arrival board, with its
  delay, until it pulls in. The picture sharpens each day.
- ViaggiaTreno's API answers scripts with 403 (it's meant for its own web page), so Puntuale doesn't use it.
- FlightAware's Personal tier only reaches ~10 days back; Puntuale keeps every finished flight it sees,
  so history for routes you fly grows over time.
- AeroDataBox's on-time share is estimated from its delay percentiles (marked "about").

## Deploy (Raspberry Pi / any Docker host)

```sh
# 1. Put the folder on the server, e.g. ~/docker/puntuale, then:
cd ~/docker/puntuale
mkdir -p data
cp .env.example .env && nano .env        # keys, ntfy token, PUBLIC_URL

# 2. Build and start (listens on 127.0.0.1 only, on PORT from .env, default 8330)
docker compose up -d --build
docker logs -f puntuale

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

## Android app (optional)

`android/` is a small native shell around the web app: its own icon and window, back button, location
prompt for "Use my location", downloads (data export), and links to maps or websites opened in other apps.
It stores only your server address; everything else stays on the server, so the app rarely needs updating.

- **Get it**: download the APK from this repo's Releases page. The *Android app* workflow builds it on
  GitHub with the official Android SDK: run it from the Actions tab with *release* ticked (or push a tag
  like `app-v1.0.1`) to publish a new version. Locally: `ANDROID_HOME=... android/build.sh`.
- **First start** asks for the server address, e.g. `https://myserver.my-tailnet.ts.net:10017`.
  Change it later by long-pressing the app icon → *Server address*.
- **Notification taps open the app**: set `CLICK_URL=puntuale://open` in `.env` and restart.
- **Updates over the top** need the same signing key every time. Make one once, keep it safe, and add it
  to the repo as Actions secrets `ANDROID_KEYSTORE_B64` and `ANDROID_KEYSTORE_PASSWORD`:

  ```sh
  keytool -genkeypair -keystore puntuale.jks -alias puntuale -keyalg RSA -keysize 3072 -validity 10000 -dname "CN=Puntuale"
  base64 -w0 puntuale.jks   # paste as ANDROID_KEYSTORE_B64
  ```

  Without them each build gets a throwaway key, so uninstall the old app before installing a new one.

## Publishing the code (needed for Transitous)

Transitous only serves open-source, non-commercial apps, sends no keys, and asks for a contact in the
User-Agent. Publish this folder (MIT licence included) and point `TRANSITOUS_CONTACT` at it:

```sh
git init -b main && git add . && git commit -m "Puntuale"
gh repo create puntuale --public --source . --push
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

Puntuale is MIT-licensed. Rail data: National Rail Enquiries (Darwin, HSP). Journey planning powered by
TfL Open Data (contains OS data © Crown copyright and database rights) and [Transitous](https://transitous.org/sources/)
(© OpenStreetMap contributors). Airports: [mwgg/Airports](https://github.com/mwgg/Airports) (MIT).
GB stations: [davwheat/uk-railway-stations](https://github.com/davwheat/uk-railway-stations) (ODbL; the
derived `app/data/uk_stations.json` stays under the ODbL). Flight data: FlightAware, AeroDataBox.
Icons adapted from Material Symbols (Apache 2.0). Typeface: [Barlow](https://github.com/jpt/barlow) by Jeremy Tribby
(SIL Open Font License 1.1, see `static/fonts/`). Destination photos: Wikimedia Commons contributors, under the licence
shown with each photo; they are downloaded at run time and never stored in this repository. Map coastlines:
[Natural Earth](https://www.naturalearthdata.com/) 1:50m land (public domain) via [world-atlas](https://github.com/topojson/world-atlas)
(ISC), simplified by `tools/make_land.py`.
