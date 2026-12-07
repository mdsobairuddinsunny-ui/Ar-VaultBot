import os
from dotenv import load_dotenv

load_dotenv()

# ---------- Secrets (come from the .env file on the server) ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
KEY_PEPPER = os.getenv("KEY_PEPPER", "change-this")
DB_PATH = os.getenv("DB_PATH", "vault.db")
PROXY_URL = os.getenv("PROXY_URL") or None

# ---------- Branding ----------
VERSION = "V1"      # change to V2, V3... when you update the bot
BRAND = "Vault"

# Colors Bangla is under JioHotstar
OTTS = ["JioHotstar", "Zee5", "SunNXT", "SonyLIV"]

LANGS = {
    "bengali": "Bengali (বাংলা)",
    "hindi": "Hindi (हिन्दी)",
    "tamil": "Tamil (தமிழ்)",
    "telugu": "Telugu (తెలుగు)",
    "malayalam": "Malayalam (മലയാളം)",
    "kannada": "Kannada (ಕನ್ನಡ)",
    "marathi": "Marathi (मराठी)",
    "gujarati": "Gujarati (ગુજરાતી)",
    "punjabi": "Punjabi (ਪੰਜਾਬੀ)",
    "odia": "Odia (ଓଡ଼ିଆ)",
    "assamese": "Assamese (অসমীয়া)",
    "bhojpuri": "Bhojpuri (भोजपुरी)",
    "english": "English",
}

# ---------- Scheduler ----------
# All times are IST. Windows are wide on purpose.
# The bot also checks outside these windows, only less often, so it is 24/7.
HOT_INTERVAL = 20        # seconds between checks inside a hot window
IDLE_INTERVAL = 180      # seconds between checks outside hot windows
MAX_AGE_HOURS = 36       # never announce anything older than this

HOT = {
    "JioHotstar": [("06:00", "11:00"), ("17:00", "23:59"), ("00:00", "01:00")],
    "SonyLIV":    [("12:00", "14:30"), ("17:00", "23:30")],
    "Zee5":       [("17:00", "23:30"), ("06:00", "09:00")],
    "SunNXT":     [("17:00", "23:30"), ("06:00", "09:00")],
}

# ---------- Thumbnail rules ----------
THUMB_WAIT_SECONDS = 60   # wait up to this long for a proper thumbnail, then send
THUMB_RETRY_EVERY = 6     # seconds between thumbnail retries
THUMB_MIN_WIDTH = 640     # reject images narrower than this
THUMB_MIN_RATIO = 1.5     # width / height must be at least this, so only horizontal 16:9-style images pass
THUMB_MAX_RATIO = 2.0     # and at most this, so ultra-wide banners are rejected
