"""Runtime configuration, read once from environment variables (see .env.example)."""
import logging
import os
import re

APP_NAME = "NaspiFly"
VERSION = "1.0.0"


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_number(name, default):
    """A number from the environment, of the default's type; one that can't be read is said so in the log."""
    try:
        return type(default)(env(name, default))
    except ValueError:
        logging.getLogger("naspifly.config").warning("%s=%r is not a number: using %s", name, env(name), default)
        return default


DATA_DIR = env("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "naspifly.db")
OLD_DB_PATH = os.path.join(DATA_DIR, "puntuale.db")  # its name when the app was called Puntuale
def env_on(name):
    """A switch that is on unless set to 0, false, no or off."""
    return env(name, "1").lower() not in ("0", "false", "no", "off")


PUBLIC_URL = env("PUBLIC_URL", "").rstrip("/")
# Where tapping a notification goes. Set to naspifly://open to open the Android app instead of the browser.
CLICK_URL = (env("CLICK_URL", "") or PUBLIC_URL).rstrip("/")
HOME_TZ = env("HOME_TZ", "Europe/London")
SCHEDULER_ENABLED = env_on("SCHEDULER_ENABLED")

# ntfy (your self-hosted server)
NTFY_URL = env("NTFY_URL", "http://127.0.0.1:8092").rstrip("/")
NTFY_TOPIC = env("NTFY_TOPIC", "travel")
NTFY_TOKEN = env("NTFY_TOKEN")

# FlightAware AeroAPI (Personal tier: first $5 of queries each month are free)
FLIGHTAWARE_API_KEY = env("FLIGHTAWARE_API_KEY")
FLIGHTAWARE_URL = env("FLIGHTAWARE_URL", "https://aeroapi.flightaware.com/aeroapi").rstrip("/")
FLIGHTAWARE_BUDGET_USD = env_number("FLIGHTAWARE_BUDGET_USD", 4.50)

# AeroDataBox (via RapidAPI or API.Market). The free Basic plan meters 400 API units a month:
# a flight lookup costs 2, delay stats 6. The app stops at AERODATABOX_MAX_UNITS_PER_MONTH.
AERODATABOX_API_KEY = env("AERODATABOX_API_KEY")
AERODATABOX_VIA = env("AERODATABOX_VIA", "rapidapi").lower()
AERODATABOX_MAX_UNITS = env_number("AERODATABOX_MAX_UNITS_PER_MONTH", 380)

# Rail Data Marketplace (raildata.org.uk): Historic Service Performance + Live Departure Board


def rdm_base(url: str) -> str:
    """Product root from either the root or a full operation URL copied off a Specification tab."""
    url = url.strip().rstrip("/")
    url = re.sub(r"/(serviceMetrics|serviceDetails)$", "", url)
    return re.sub(r"/Get[A-Za-z]+(/[^/]*)?$", "", url)


HSP_API_KEY = env("HSP_API_KEY")
HSP_URL = rdm_base(env("HSP_URL", "https://api1.raildata.org.uk/1010-historical-service-performance-_hsp_1_1"))
LDB_API_KEY = env("LDB_API_KEY")
LDB_URL = rdm_base(env("LDB_URL", "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120"))

# Destination photos on the trip cards, fetched by the Pi from Wikimedia Commons (place names only).
DESTINATION_PHOTOS = env_on("DESTINATION_PHOTOS")

# Italian trains: timetables from Transitous (needs TRANSITOUS_CONTACT), live running from RFI's station
# boards, the same feed as the screens in every Italian station, for every operator. No key.
RFI_URL = env("RFI_URL", "https://iechub.rfi.it/ArriviPartenze/ArrivalsDepartures").rstrip("/")
ITALIAN_TRAINS_ENABLED = env_on("ITALIAN_TRAINS_ENABLED")

# Where planes are: free ADS-B feeds (adsb.lol, then adsb.fi), asked by the aircraft's registration only.
# They show your plane on the map before take-off (while it flies in) and in the air, for free. 0 switches them off
# (FlightAware's paid position, capped by FLIGHTAWARE_BUDGET_USD, is then the only source).
ADSB_POSITIONS = env_on("ADSB_POSITIONS")
ADSB_URLS = [u.strip().rstrip("/") for u in env("ADSB_URLS", "https://api.adsb.lol/v2,https://opendata.adsb.fi/api/v2").split(",") if u.strip()]

# Airport weather (METAR) from aviationweather.gov, by airport code only: fog, storms, snow and strong wind are
# named as likely reasons for a delay. 0 switches it off.
AIRPORT_WEATHER = env_on("AIRPORT_WEATHER")
METAR_URL = env("METAR_URL", "https://aviationweather.gov/api/data/metar").rstrip("/")

# Kit, your packing app on the same Pi: its luggage lists show on the trip page and in the packing pushes.
# Kit only answers on loopback, so this is http://127.0.0.1:8330. Empty switches the link off.
KIT_URL = env("KIT_URL", "").rstrip("/")

# TfL Unified API (app key optional, raises rate limits)
TFL_APP_KEY = env("TFL_APP_KEY")

# Transitous (MOTIS 2). Its usage policy requires an open-source app and a contact in the User-Agent.
TRANSITOUS_URL = env("TRANSITOUS_URL", "https://api.transitous.org").rstrip("/")
TRANSITOUS_CONTACT = env("TRANSITOUS_CONTACT")  # e.g. https://github.com/<you>/NaspiFly or an email
TRANSITOUS_MAX_PLANS_PER_DAY = env_number("TRANSITOUS_MAX_PLANS_PER_DAY", 150)


def user_agent(contact: bool = True):
    """The app's name and version, with TRANSITOUS_CONTACT for the providers that ask who is calling. Feeds that would
    learn which plane you are on (ADS-B) or where you fly (airport weather) get the plain one: no name or address."""
    if not contact:
        return f"{APP_NAME}/{VERSION}"
    return f"{APP_NAME}/{VERSION} (+{TRANSITOUS_CONTACT or 'self-hosted'})"
