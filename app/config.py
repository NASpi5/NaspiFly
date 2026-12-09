"""Runtime configuration, read once from environment variables (see .env.example)."""
import logging
import os
import re

APP_NAME = "Puntuale"
VERSION = "1.0.0"


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_number(name, default):
    """A number from the environment, of the default's type; one that can't be read is said so in the log."""
    try:
        return type(default)(env(name, default))
    except ValueError:
        logging.getLogger("puntuale.config").warning("%s=%r is not a number: using %s", name, env(name), default)
        return default


DATA_DIR = env("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "puntuale.db")
HOST = env("HOST", "127.0.0.1")
PORT = env_number("PORT", 8330)
def env_on(name):
    """A switch that is on unless set to 0, false, no or off."""
    return env(name, "1").lower() not in ("0", "false", "no", "off")


PUBLIC_URL = (env("PUBLIC_URL", "") or "").rstrip("/")
# Where tapping a notification goes. Set to puntuale://open to open the Android app instead of the browser.
CLICK_URL = (env("CLICK_URL", "") or PUBLIC_URL).rstrip("/")
HOME_TZ = env("HOME_TZ", "Europe/London")
SCHEDULER_ENABLED = env_on("SCHEDULER_ENABLED")

# ntfy (your self-hosted server)
NTFY_URL = (env("NTFY_URL", "http://127.0.0.1:8092") or "").rstrip("/")
NTFY_TOPIC = env("NTFY_TOPIC", "travel")
NTFY_TOKEN = env("NTFY_TOKEN")

# FlightAware AeroAPI (Personal tier: first $5 of queries each month are free)
FLIGHTAWARE_API_KEY = env("FLIGHTAWARE_API_KEY")
FLIGHTAWARE_URL = env("FLIGHTAWARE_URL", "https://aeroapi.flightaware.com/aeroapi").rstrip("/")
FLIGHTAWARE_BUDGET_USD = env_number("FLIGHTAWARE_BUDGET_USD", 4.50)

# AeroDataBox (via RapidAPI or API.Market). The free Basic plan meters 400 API units a month:
# a flight lookup costs 2, delay stats 6. The app stops at AERODATABOX_MAX_UNITS_PER_MONTH.
AERODATABOX_API_KEY = env("AERODATABOX_API_KEY")
AERODATABOX_VIA = (env("AERODATABOX_VIA", "rapidapi") or "rapidapi").lower()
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

# TfL Unified API (app key optional, raises rate limits)
TFL_APP_KEY = env("TFL_APP_KEY")

# Transitous (MOTIS 2). Its usage policy requires an open-source app and a contact in the User-Agent.
TRANSITOUS_URL = env("TRANSITOUS_URL", "https://api.transitous.org").rstrip("/")
TRANSITOUS_CONTACT = env("TRANSITOUS_CONTACT")  # e.g. https://github.com/<you>/puntuale or an email
TRANSITOUS_MAX_PLANS_PER_DAY = env_number("TRANSITOUS_MAX_PLANS_PER_DAY", 150)


def user_agent():
    contact = TRANSITOUS_CONTACT or "self-hosted"
    return f"{APP_NAME}/{VERSION} (+{contact})"
